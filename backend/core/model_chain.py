"""Build and execute a single-point, front-side PV simulation."""

import asyncio
import hashlib
import json
import math
import time
from dataclasses import dataclass
from datetime import timezone
from itertools import product
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from config import settings
from core.executor import safe_execute
from core.pan_parser import _get_float


class ChainInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ACCable(ChainInput):
    length_m: float = Field(ge=0, le=100_000)
    cross_section_mm2: float = Field(gt=0, le=100_000)
    voltage_v: float = Field(gt=0, le=100_000)
    power_factor: float = Field(gt=0, le=1)
    phases: Literal[1, 3] = 3


class ChainConfig(ChainInput):
    timestamp: AwareDatetime
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    ghi: float = Field(ge=0, le=2000)
    dni: float | None = Field(default=None, ge=0, le=2000)
    dhi: float | None = Field(default=None, ge=0, le=2000)
    air_temperature: float = Field(ge=-90, le=85)
    wind_speed: float | None = Field(default=None, ge=0, le=100)
    tilt: float = Field(ge=0, le=90)
    azimuth: float = Field(ge=0, le=360)
    albedo: float = Field(default=0.2, ge=0, le=1)
    panel_id: int = Field(gt=0, strict=True)
    inverter_id: int = Field(gt=0, strict=True)
    modules_per_string: int = Field(ge=1, le=1000, strict=True)
    parallel_strings: int = Field(ge=1, le=1000, strict=True)
    dc_resistance_ohm: float | None = Field(default=None, ge=0, le=1000)
    ac_cable: ACCable | None = None
    use_database_relations: bool = True
    transposition_model: Literal["isotropic_model", "hay_model"] | None = None
    temperature_model: Literal["linear_temp_model", "faiman_temp_model"] | None = None

    @model_validator(mode="after")
    def require_radiation_pair(self):
        if (self.dni is None) != (self.dhi is None):
            raise ValueError("实测 DNI 和 DHI 必须同时输入，也可同时留空让系统执行辐照分离")
        return self


class RunChainRequest(ChainInput):
    config: ChainConfig
    plan_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class ChainError(Exception):
    def __init__(self, message, *, code="invalid_chain", node=None, completed=None):
        super().__init__(message)
        self.code = code
        self.node = node
        self.completed = completed or []


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    models: tuple[str, ...]
    bindings: dict[str, str]
    outputs: dict[str, str]
    reason: str


def chain_steps(config: ChainConfig) -> list[Step]:
    transposition = (config.transposition_model,) if config.transposition_model else (
        ("hay_model", "isotropic_model") if config.dni is not None else ("isotropic_model", "hay_model")
    )
    temperature = (config.temperature_model,) if config.temperature_model else (
        ("faiman_temp_model", "linear_temp_model") if config.wind_speed is not None else ("linear_temp_model",)
    )
    if config.wind_speed is None and config.temperature_model == "faiman_temp_model":
        raise ChainError("Faiman 温度模型需要风速", node="temperature")
    steps = [
        Step("solar", "太阳位置", ("solar_position",), {
            "latitude": "config.latitude", "longitude": "config.longitude",
            "datetime": "context.utc_datetime", "timezone": "context.utc",
        }, {"altitude": "°", "azimuth": "°", "zenith": "°", "is_daytime": ""},
             "根据位置与带时区的时间计算太阳几何"),
        Step("radiation", "辐照输入预处理", (), {
            "timestamp": "config.timestamp", "ghi": "config.ghi", "dni": "config.dni",
            "dhi": "config.dhi", "is_daytime": "solar.is_daytime", "zenith": "solar.zenith",
        }, {"ghi": "W/m²", "bni": "W/m²", "dhi": "W/m²", "dni_extra": "W/m²", "zenith": "°"},
             "计算地外法向辐照度，并将夜间的发电用辐照量归零"),
    ]
    if config.dni is None:
        steps.append(Step("decomposition", "Erbs 辐照分离", ("erbs_model",), {
            "ghi": "radiation.ghi", "e0": "radiation.dni_extra", "solar_zenith": "radiation.zenith",
        }, {"dhi": "W/m²", "bni": "W/m²"}, "缺少实测 DNI 和 DHI，使用 GHI 和太阳几何反推"))
    radiation_source = "radiation" if config.dni is not None else "decomposition"
    steps.extend([
        Step("poa", "倾斜面辐照", transposition, {
            "ghi": "radiation.ghi", "dhi": f"{radiation_source}.dhi", "bni": f"{radiation_source}.bni",
            "solar_zenith": "radiation.zenith", "solar_azimuth": "solar.azimuth",
            "surface_tilt": "config.tilt", "surface_azimuth": "config.azimuth",
            "albedo": "config.albedo", "dni_extra": "radiation.dni_extra",
        }, {"gti": "W/m²", "bc": "W/m²", "dc": "W/m²", "dg": "W/m²"},
             "将水平面气象辐照转换为组件平面的直射、散射和地面反射"),
        Step("aoi", "入射角", ("aoi_calculator",), {
            "alpha": "solar.altitude", "gamma_s": "solar.azimuth",
            "beta": "config.tilt", "gamma_c": "config.azimuth",
        }, {"AOI": "°"}, "计算太阳光相对组件表面的入射角"),
        Step("optical", "反射修正", ("martin_model",), {
            "bc": "poa.bc", "dc": "poa.dc", "dg": "poa.dg", "aoi": "aoi.AOI",
            "surface_tilt": "config.tilt",
        }, {"geff": "W/m²"}, "按入射角和辐照分量求组件有效辐照度"),
        Step("temperature", "电池温度", temperature, {
            "tamb": "config.air_temperature", "gc": "poa.gti", "wind_speed": "config.wind_speed",
        }, {"t_cell": "°C"}, "使用倾斜面总辐照度和气温，有风速时优先使用 Faiman"),
        Step("module", "光伏组件电性能", ("pv_diode",), {
            **{field: f"panel.{field}" for field in (
                "isc", "voc", "imp", "vmp", "temp_coeff", "g_ref", "t_ref", "r_series", "r_shunt", "gamma", "ns"
            )},
            "g_poa": "optical.geff", "t_cell": "temperature.t_cell",
        }, {"impp": "A", "vmpp": "V", "pmpp": "W"}, "使用组件库电学参数求单块组件最大功率点"),
        Step("dc", "阵列与直流侧", ("dc_cable_loss",) if config.dc_resistance_ohm is not None else (), {
            "ns": "config.modules_per_string", "np": "config.parallel_strings",
            "i_mpp": "module.impp", "v_mpp": "module.vmpp",
            **({"r_dc_wire": "config.dc_resistance_ohm"} if config.dc_resistance_ohm is not None else {}),
        }, {"p_mpp": "W", "p_dc_loss": "W", "p_dc_out": "W"},
             "按串并联汇总阵列功率" + ("并扣减直流电缆损失" if config.dc_resistance_ohm is not None else "")),
        Step("inverter", "逆变器", ("inverter_ond_curve", "inverter_from_ond", "inverter_sandia"), {
            **{field: f"inverter.{field}" for field in (
                "p_aco", "p_dco", "p_so", "c_o", "pdc_points", "pac_points"
            )},
            "p_dc": "dc.p_dc_out",
        }, {"p_ac": "W", "p_loss": "W", "efficiency": ""}, "根据 OND 设备数据计算单台逆变器交流功率"),
    ])
    if config.ac_cable:
        steps.extend([
            Step("ac_current", "交流线电流", (), {
                "p_ac": "inverter.p_ac", "voltage_v": "ac.voltage_v",
                "power_factor": "ac.power_factor", "phases": "ac.phases",
            }, {"i_ac": "A"}, "按相数、电压和功率因数换算交流有效值电流"),
            Step("ac_loss", "交流电缆损失", ("ac_cable_loss",), {
                "length": "ac.length_m", "cross_section": "context.cross_section_m2",
                "phases": "ac.phases", "i_ac": "ac_current.i_ac",
            }, {"p_ac_loss": "W"}, "按电缆长度、截面积和线电流计算欧姆损失"),
            Step("net", "交流电缆后净功率", (), {
                "p_ac": "inverter.p_ac", "p_ac_loss": "ac_loss.p_ac_loss",
            }, {"power": "W"}, "在逆变器输出功率上扣减已配置的交流电缆损失"),
        ])
    return steps


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _ond_curve(curves):
    for band in ("mid", "low", "high"):
        curve = curves.get(band) or {}
        pdc = curve.get("pdc_list") or []
        pac = curve.get("pac_list") or []
        if len(pdc) < 2 or len(pdc) != len(pac):
            continue
        if any(not _finite(dc) or not _finite(ac) or not 0 <= ac <= dc for dc, ac in zip(pdc, pac)):
            continue
        if any(left >= right for left, right in zip(pdc, pdc[1:])):
            continue
        return band, pdc, pac
    return None, None, None


def _device_sources(config, panel, inverter):
    if panel.is_bifacial:
        raise ChainError("首版支持单面组件，请从组件库选择单面型号", node="module")
    panel_source = {field: getattr(panel, field) for field in (
        "isc", "voc", "imp", "vmp", "temp_coeff", "g_ref", "t_ref", "r_series", "r_shunt", "gamma"
    )}
    positive = ("isc", "voc", "imp", "vmp", "g_ref", "r_shunt", "gamma")
    invalid = [
        field for field, value in panel_source.items()
        if not _finite(value) or (field in positive and value <= 0)
        or (field == "r_series" and value < 0)
    ]
    if invalid:
        raise ChainError(f"组件参数无效或缺失：{', '.join(invalid)}", node="module")
    if panel.imp > panel.isc or panel.vmp > panel.voc:
        raise ChainError("组件最大功率点的电压或电流超出器件规格", node="module")
    cells = _get_float(panel.raw_content or "", "NCelS", 0)
    notes = ["组件电性能沿用现有单二极管近似，首版结果用于单点试算。"]
    if _finite(cells) and 1 <= cells <= 1000 and float(cells).is_integer():
        panel_source["ns"] = int(cells)
    else:
        panel_source["ns"] = 60
        notes.append("组件文件缺少有效 NCelS，单二极管模型按 60 个串联电池计算。")

    rated_ac = inverter.p_aco
    if not _finite(rated_ac) or rated_ac <= 0:
        rated_ac = inverter.pac_nom * 1000 if _finite(inverter.pac_nom) else None
    if not _finite(rated_ac) or rated_ac <= 0:
        raise ChainError("逆变器缺少有效的额定交流功率", node="inverter")
    band, pdc_points, pac_points = _ond_curve(inverter.efficiency_curves or {})
    valid_fit = (all(_finite(value) for value in (inverter.p_dco, inverter.p_so, inverter.c_o))
                 and inverter.p_dco >= rated_ac and inverter.p_dco > inverter.p_so >= 0)
    if band is None and not valid_fit:
        raise ChainError("逆变器缺少有效 OND 功率曲线或拟合参数", node="inverter")
    inverter_source = {
        "p_aco": rated_ac, "curve_band": band, "pdc_points": pdc_points, "pac_points": pac_points,
        "p_dco": inverter.p_dco if valid_fit else None, "p_so": inverter.p_so if valid_fit else None,
        "c_o": inverter.c_o if valid_fit else None,
    }
    if config.dc_resistance_ohm is None:
        notes.append("未配置直流电缆损失，逆变器输入使用阵列最大功率点功率。")
    if config.ac_cable is None:
        notes.append("输出位置为逆变器出口。")
    utc = config.timestamp.astimezone(timezone.utc)
    context = {"utc_datetime": utc.replace(tzinfo=None).isoformat(), "utc": "UTC"}
    if config.ac_cable:
        context["cross_section_m2"] = config.ac_cable.cross_section_mm2 / 1_000_000
    return {
        "config": config.model_dump(mode="json"), "panel": panel_source, "inverter": inverter_source,
        "ac": config.ac_cable.model_dump() if config.ac_cable else {}, "context": context,
    }, notes


def _source_hash(entry):
    return hashlib.sha256(Path(entry["model_path"]).read_bytes()).hexdigest()


def _model_option(step, name, registry, sources):
    entry = registry.get(name)
    if entry is None:
        raise ChainError(f"模型 {name} 未注册", node=step.id)
    meta = entry["meta"]
    inputs = {field["name"]: field for field in meta.get("inputs", [])}
    bindings = {}
    for key, ref in step.bindings.items():
        source, field = ref.split(".")
        if source in sources and sources[source][field] is None:
            continue
        if key in inputs or step.id == "module":
            bindings[key] = ref
    missing = [key for key, field in inputs.items() if field.get("required", True) and key not in bindings]
    if missing:
        raise ChainError(f"{name} 缺少必需输入：{', '.join(missing)}", node=step.id)
    declared = {field["name"]: field.get("unit", "") for field in meta.get("outputs", [])}
    if any(declared.get(key) != unit for key, unit in step.outputs.items()):
        raise ChainError(f"{name} 的输出或单位与计算阶段不兼容", node=step.id)
    try:
        digest = _source_hash(entry)
    except OSError as exc:
        raise ChainError(f"无法读取模型 {name}", node=step.id) from exc
    timeout = (meta.get("execution") or {}).get("timeout", settings.MODEL_TIMEOUT)
    if not _finite(timeout) or timeout <= 0:
        raise ChainError(f"{name} 的执行超时配置无效", node=step.id)
    return {
        "model": name, "model_title": meta.get("title", name), "version": meta.get("version", ""),
        "code_hash": digest, "bindings": bindings, "timeout_seconds": min(timeout, 30),
        "defaults": {key: field["default"] for key, field in inputs.items() if key not in bindings and "default" in field},
    }


def _targets(name, relation, registry, relations):
    declared = registry[name]["meta"].get("related_models") or {}
    return set(declared.get(relation, [])) | set(relations.get(name, {}).get(relation, []))


def _compatible(options, registry, relations):
    names = [option["model"] for option in options if option["model"]]
    selected = set(names)
    upstream = set()
    for name in names:
        missing = _targets(name, "depends_on", registry, relations) - selected
        if missing:
            return f"{name} 缺少依赖：{', '.join(sorted(missing))}"
        conflicts = _targets(name, "conflicts_with", registry, relations) & selected
        if conflicts:
            return f"{name} 与 {', '.join(sorted(conflicts))} 冲突"
        if _targets(name, "depends_on", registry, relations) - upstream:
            return f"{name} 的依赖顺序与物理流程冲突"
        upstream.add(name)
    return None


def build_chain(config, panel, inverter, registry, relations):
    sources, notes = _device_sources(config, panel, inverter)
    if not config.use_database_relations:
        notes.append("本方案按内置物理流程和模型元数据构链，模型关系表中的约束未参与本次构链。")
    steps = chain_steps(config)
    options = []
    for step in steps:
        if not step.models:
            options.append([{"model": None, "bindings": step.bindings}])
            continue
        available, rejected = [], []
        for name in step.models:
            try:
                available.append(_model_option(step, name, registry, sources))
            except ChainError as exc:
                rejected.append(str(exc))
        if not available:
            raise ChainError("；".join(rejected), node=step.id)
        options.append(available)

    for combination in product(*options):
        reason = _compatible(combination, registry, relations)
        if reason is None:
            break
    else:
        raise ChainError(f"没有满足依赖与冲突约束的模型组合：{reason}")

    nodes = []
    model_nodes = {}
    available_outputs = {name: set(values) for name, values in sources.items()}
    for step, option in zip(steps, combination):
        for ref in option["bindings"].values():
            source, field = ref.split(".")
            if field not in available_outputs.get(source, set()):
                raise ChainError(f"无法绑定输入 {ref}", node=step.id)
        dependencies = [
            source for ref in option["bindings"].values()
            if (source := ref.split(".")[0]) not in sources
        ]
        name = option["model"]
        reason = step.reason
        if step.id == "inverter" and name == "inverter_ond_curve":
            band_label = {"mid": "中压", "low": "低压", "high": "高压"}[sources["inverter"]["curve_band"]]
            reason = f"使用 OND {band_label}档功率曲线插值，超过曲线范围时取末端交流功率"
        if name:
            dependencies.extend(model_nodes[target] for target in sorted(
                _targets(name, "depends_on", registry, relations)
            ))
            model_nodes[name] = step.id
        nodes.append({
            "id": step.id, "title": step.title, "reason": reason, "outputs": step.outputs,
            "depends_on": list(dict.fromkeys(dependencies)), **option,
        })
        available_outputs[step.id] = set(step.outputs)

    target = "ac_cable_outlet" if config.ac_cable else "inverter_outlet"
    spec = {"schema_version": 1, "nodes": nodes, "source_values": sources, "output_point": target, "notes": notes}
    fingerprint = hashlib.sha256(json.dumps(spec, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return {"plan_id": fingerprint, **spec}


def _radiation(inputs):
    from pandas import Timestamp
    from pvlib.irradiance import get_extra_radiation

    daytime = inputs["is_daytime"]
    timestamp = Timestamp(inputs["timestamp"])
    return {
        "ghi": inputs["ghi"] if daytime else 0.0,
        "bni": (inputs["dni"] or 0.0) if daytime else 0.0,
        "dhi": (inputs["dhi"] or 0.0) if daytime else 0.0,
        "dni_extra": float(get_extra_radiation(timestamp)),
        # Irradiance models accept daytime zenith only; the geometry output preserves actual zenith.
        "zenith": min(inputs["zenith"], 90.0),
    }


def _array_power(inputs):
    power = inputs["ns"] * inputs["np"] * inputs["i_mpp"] * inputs["v_mpp"]
    return {"p_mpp": power, "p_dc_loss": 0.0, "p_dc_out": power}


def _ac_current(inputs):
    phase_factor = math.sqrt(3) if inputs["phases"] == 3 else 1
    return {"i_ac": inputs["p_ac"] / (phase_factor * inputs["voltage_v"] * inputs["power_factor"])}


def _net_power(inputs):
    if not 0 <= inputs["p_ac_loss"] <= inputs["p_ac"]:
        raise ValueError("交流电缆损失超出逆变器输出功率，请核查电缆和电压配置")
    return {"power": inputs["p_ac"] - inputs["p_ac_loss"]}


SYSTEM_STEPS = {"radiation": _radiation, "dc": _array_power, "ac_current": _ac_current, "net": _net_power}


async def execute_chain(plan, registry):
    values = dict(plan["source_values"])
    completed = []

    async def execute_nodes():
        for node in plan["nodes"]:
            result = await _execute_node(node, values, registry)
            values[node["id"]] = result["outputs"]
            completed.append(result)

    try:
        await asyncio.wait_for(execute_nodes(), timeout=75)
    except ChainError as exc:
        exc.completed = completed
        raise
    except asyncio.TimeoutError as exc:
        pending_node = plan["nodes"][len(completed)]["id"]
        raise ChainError("模型链试算超时", code="execution_failed", node=pending_node, completed=completed) from exc

    has_ac_loss = plan["output_point"] == "ac_cable_outlet"
    return {
        "plan_id": plan["plan_id"], "output_point": plan["output_point"],
        "power_w": values["net"]["power"] if has_ac_loss else values["inverter"]["p_ac"],
        "inverter_power_w": values["inverter"]["p_ac"],
        "dc_power_w": values["dc"]["p_dc_out"], "dc_loss_w": values["dc"]["p_dc_loss"],
        "ac_loss_w": values["ac_loss"]["p_ac_loss"] if has_ac_loss else None,
        "is_daytime": values["solar"]["is_daytime"], "nodes": completed,
    }


async def _execute_node(node, values, registry):
    inputs = {}
    for key, ref in node["bindings"].items():
        source, field = ref.split(".")
        inputs[key] = values[source][field]
    start = time.monotonic()
    try:
        if node["model"] is None:
            result = SYSTEM_STEPS[node["id"]](inputs)
        else:
            entry = registry[node["model"]]
            if _source_hash(entry) != node["code_hash"]:
                raise ChainError("模型代码已变更，请重新生成方案", code="stale_plan", node=node["id"])
            result, _ = await safe_execute(entry["model_path"], inputs, timeout=node["timeout_seconds"])
            if _source_hash(entry) != node["code_hash"]:
                raise ChainError("执行期间模型代码已变更，请重新生成方案", code="stale_plan", node=node["id"])
        outputs = {key: result[key] for key in node["outputs"]}
        for key, value in outputs.items():
            valid = isinstance(value, bool) if key == "is_daytime" else _finite(value)
            if not valid:
                raise ValueError(f"输出 {key} 不是有效数值")
        if node["id"] == "inverter" and not 0 <= outputs["p_ac"] <= inputs["p_dc"] + 1e-4:
            raise ValueError("逆变器交流功率超出直流输入，请核查 OND 参数")
        if node["id"] == "dc" and not 0 <= outputs["p_dc_loss"] <= outputs["p_mpp"]:
            raise ValueError("直流电缆损失超出阵列功率，请核查等效电阻")
    except ChainError:
        raise
    except Exception as exc:
        raise ChainError(str(exc), code="execution_failed", node=node["id"]) from exc
    return {
        "id": node["id"], "inputs": inputs, "outputs": outputs,
        "elapsed_ms": round((time.monotonic() - start) * 1000, 2),
    }
