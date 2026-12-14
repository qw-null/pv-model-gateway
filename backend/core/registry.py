import logging
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Optional
from config import settings

logger = logging.getLogger("registry")


class ModelRegistry:
    """
    模型注册表：扫描 models_repo 目录，加载所有合法模型。
    每个模型目录结构：
        models_repo/
            {model_name}/
                meta.py    ← 包含 MODEL_META 字典
                model.py   ← 包含 run(inputs) 函数
    """

    def __init__(self):
        self._registry: dict[str, dict] = {}  # {name: {meta, model_path, meta_path}}
        self._lock = RLock()

    @contextmanager
    def transaction(self):
        """串行修改注册表，失败时恢复修改前的快照。"""
        with self._lock:
            previous = dict(self._registry)
            try:
                yield
            except BaseException:
                self._registry = previous
                raise

    def scan(self) -> dict:
        """扫描并加载所有模型，返回注册表快照"""
        with self._lock:
            loaded = {}
            models_dir = settings.MODELS_DIR

            if not models_dir.exists():
                logger.warning(f"模型目录不存在: {models_dir}")
            else:
                for model_dir in models_dir.iterdir():
                    if not model_dir.is_dir() or model_dir.name.startswith(".publish-"):
                        continue
                    try:
                        entry = self._load_model_dir(model_dir)
                        loaded[entry["meta"]["name"]] = entry
                    except Exception as e:
                        logger.warning(f"跳过模型目录 {model_dir.name}: {e}")

            self._registry = loaded
            logger.info(f"模型扫描完成，共加载 {len(loaded)} 个模型: {list(loaded)}")
            return dict(loaded)

    def _load_model_dir(self, model_dir: Path) -> dict:
        """完整读取模型后返回注册项，加载失败时向调用方抛出异常。"""
        meta_file = model_dir / "meta.py"
        model_file = model_dir / "model.py"

        if not meta_file.is_file():
            raise FileNotFoundError(f"{model_dir.name} 缺少 meta.py")
        if not model_file.is_file():
            raise FileNotFoundError(f"{model_dir.name} 缺少 model.py")

        meta = self._load_meta(meta_file)
        if not isinstance(meta, dict) or not isinstance(meta.get("name"), str) or not meta["name"]:
            raise ValueError("MODEL_META 必须是包含非空 name 字符串的字典")

        return {
            "meta": meta,
            "model_path": str(model_file),
            "meta_path": str(meta_file),
            "dir": str(model_dir),
        }

    def _load_meta(self, meta_file: Path) -> dict:
        """动态加载 meta.py，提取 MODEL_META"""
        # 直接编译源文件，避免同秒、同长度更新命中旧的字节码缓存。
        namespace = {"__name__": "_meta_loader", "__file__": str(meta_file)}
        exec(compile(meta_file.read_bytes(), str(meta_file), "exec"), namespace)

        if "MODEL_META" not in namespace:
            raise AttributeError(f"{meta_file} 中未找到 MODEL_META")

        return namespace["MODEL_META"]

    def get(self, name: str) -> Optional[dict]:
        with self._lock:
            return self._registry.get(name)

    def all(self) -> dict:
        with self._lock:
            return dict(self._registry)

    def names(self) -> list:
        with self._lock:
            return list(self._registry.keys())

    def reload(self, name: str = None):
        """重新扫描全部模型，或加载指定的已有/新增模型。"""
        with self._lock:
            if name is None:
                return self.scan()

            previous = self._registry.get(name)
            model_dir = Path(previous["dir"]) if previous else settings.MODELS_DIR / name
            entry = self._load_model_dir(model_dir)
            if entry["meta"]["name"] != name:
                raise ValueError(f"MODEL_META.name 与待加载模型名称 '{name}' 不一致")
            self._registry[name] = entry
            return entry


# 全局单例
registry = ModelRegistry()
