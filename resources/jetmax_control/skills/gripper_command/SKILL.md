# 夹爪 PWM 命令

mode 取 absolute 时只填 target_deg，取 delta 时只填 delta_deg，单位均为 pwm_deg。相对命令必须满足驱动对命令基准的要求，PWM 缓存不得充作夹爪实测开度。通过 schema 和夹爪 profile 核对范围。
命令写入仅能核对指令目标。夹持、接触力和实际开度另外取证。取消后保持已记录的状态，禁止自动松爪。底盘刚停稳时先重采观测。
