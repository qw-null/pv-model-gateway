from bisect import bisect_right
from math import isfinite


def run(inputs: dict) -> dict:
    p_dc = float(inputs["p_dc"])
    rated_ac = float(inputs["p_aco"])
    dc_points = [float(value) for value in inputs["pdc_points"]]
    ac_points = [float(value) for value in inputs["pac_points"]]

    if not isfinite(p_dc) or p_dc < 0 or not isfinite(rated_ac) or rated_ac <= 0:
        raise ValueError("直流输入和逆变器额定功率无效")
    if len(dc_points) < 2 or len(dc_points) != len(ac_points):
        raise ValueError("OND 曲线缺少有效功率点")
    if any(not isfinite(dc) or not isfinite(ac) or not 0 <= ac <= dc
           for dc, ac in zip(dc_points, ac_points)):
        raise ValueError("OND 曲线功率点必须满足 0 ≤ Pac ≤ Pdc")
    if any(left >= right for left, right in zip(dc_points, dc_points[1:])):
        raise ValueError("OND 曲线的直流功率点必须严格递增")

    upper = bisect_right(dc_points, p_dc)
    if upper == 0:
        p_ac = 0.0
    elif upper == len(dc_points):
        p_ac = ac_points[-1]
    else:
        lower = upper - 1
        fraction = (p_dc - dc_points[lower]) / (dc_points[upper] - dc_points[lower])
        p_ac = ac_points[lower] + fraction * (ac_points[upper] - ac_points[lower])

    p_ac = min(p_ac, rated_ac)
    return {
        "p_ac": p_ac,
        "p_loss": p_dc - p_ac,
        "efficiency": p_ac / p_dc if p_dc else 0.0,
    }
