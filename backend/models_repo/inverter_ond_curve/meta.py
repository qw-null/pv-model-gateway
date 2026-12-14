MODEL_META = {
    "name": "inverter_ond_curve",
    "title": "OND 逆变器功率曲线",
    "version": "1.0.0",
    "description": "使用 OND 电压档位的直流输入与交流输出功率曲线进行分段线性插值。",
    "category": "逆变器",
    "inputs": [
        {"name": "p_dc", "type": "float", "unit": "W", "min": 0},
        {"name": "p_aco", "type": "float", "unit": "W", "min": 0},
        {"name": "pdc_points", "type": "list", "unit": "W"},
        {"name": "pac_points", "type": "list", "unit": "W"},
    ],
    "outputs": [
        {"name": "p_ac", "type": "float", "unit": "W"},
        {"name": "p_loss", "type": "float", "unit": "W"},
        {"name": "efficiency", "type": "float", "unit": ""},
    ],
    "execution": {"timeout": 8},
}
