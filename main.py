import asyncio
import json
import time
from typing import Optional

import serial
import httpx
from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
import astrbot.api.message_components as Comp
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_context import AstrAgentContext


# ---------------------------------------------------------------------------
# MicroPython 串行通信协议 (Raw REPL)
# ---------------------------------------------------------------------------

class SerialESP:
    """通过串口 Raw REPL 与 ESP32 MicroPython 通信。"""

    def __init__(self, port: str, baudrate: int = 115200, timeout: float = 5):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self._ser: Optional[serial.Serial] = None
        self._lock = asyncio.Lock()

    async def _ensure_open(self) -> serial.Serial:
        if self._ser is None or not self._ser.is_open:
            self._ser = serial.Serial(self.port, self.baudrate, timeout=self.timeout)
            # 等待 MicroPython 就绪
            await asyncio.get_event_loop().run_in_executor(None, lambda: time.sleep(2))
        return self._ser

    async def _exec_raw(self, code: str) -> bytes:
        """在 Raw REPL 中执行代码并返回输出 (MicroPython v1.28 raw REPL 协议)。"""
        ser = await self._ensure_open()

        def _run():
            ser.reset_input_buffer()
            # 进入 raw REPL: Ctrl-C + Ctrl-A
            ser.write(b"\r\x03")            # Ctrl-C 中断
            time.sleep(0.4)
            ser.read(ser.in_waiting)        # 清缓冲区
            ser.write(b"\r\x01")            # Ctrl-A 进入 raw REPL
            time.sleep(0.4)

            # 等待 raw REPL 提示符 b">"
            raw = b""
            deadline = time.time() + 3
            while b">" not in raw and time.time() < deadline:
                chunk = ser.read(64)
                if chunk:
                    raw += chunk
                else:
                    time.sleep(0.05)

            # 发送代码 + Ctrl-D
            ser.write(code.encode("utf-8"))
            ser.write(b"\x04")
            time.sleep(0.4)

            # 读取响应：OK + 2 字节 LE 长度 + 数据 + \x04
            #        或 ERR + 1 字节状态 + 2 字节 LE 长度 + 错误 + \x04
            return self._read_raw_repl_response(ser)

        return await asyncio.get_event_loop().run_in_executor(None, _run)

    def _read_raw_repl_response(self, ser: serial.Serial) -> bytes:
        """读取 MicroPython raw REPL 响应 (v1.28 旧格式: OK+数据+\\r\\n+\\x04)。"""
        # 读取直到 \x04 (EOT)
        buf = b""
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            ch = ser.read(1)
            if ch:
                buf += ch
                if ch == b"\x04":
                    break
            else:
                time.sleep(0.02)

        ser.write(b"\x02")  # 退出 raw REPL

        if buf.startswith(b"OK"):
            # OK + 数据 + \r\n + \x04 → 提取中间数据
            data = buf[2:]  # 去掉 OK
            if data.endswith(b"\r\n\x04"):
                data = data[:-3]
            elif data.endswith(b"\x04"):
                data = data[:-1]
            return data

        elif buf.startswith(b"ER"):
            # ERR + status_byte + 错误数据 + \x04
            err_data = buf[3:]
            if err_data.endswith(b"\r\n\x04"):
                err_data = err_data[:-3]
            elif err_data.endswith(b"\x04"):
                err_data = err_data[:-1]
            raise RuntimeError(f"ESP32 执行错误: {err_data.decode('utf-8', errors='replace')}")

        else:
            raise RuntimeError(f"Raw REPL 响应异常: {buf[:50]!r}")

    async def request(self, code: str) -> dict:
        """发送已格式化的 Python 代码并解析 JSON 结果。"""
        async with self._lock:
            result = await self._exec_raw(code)
            text = result.decode("utf-8", errors="replace")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                print(f"[HCtrl] JSON parse failed, raw({len(text)}): {text[:200]}")
                return {"_raw": text}

    def close(self):
        if self._ser and self._ser.is_open:
            self._ser.close()


# ---------------------------------------------------------------------------
# 命令 → MicroPython 代码模板映射
# ---------------------------------------------------------------------------

CODE_TEMPLATES = {
    # 使用 {xxx} 作为占位符，由 _serial_request 用 str.replace 替换，无需双花括号转义
    "status": (
        "import network, time, gc, machine; "
        "sta = network.WLAN(network.WLAN.IF_STA); "
        "print(json.dumps("
        "{'device':'ESP32','version':'MicroPython v1.28',"
        "'uptime':time.ticks_ms(),"
        "'free_heap':gc.mem_free(),"
        "'wifi_rssi':sta.status('rssi') if sta.isconnected() else 0,"
        "'freq_mhz':machine.freq()//1000000,"
        "'ip':sta.ipconfig('addr4')[0] if sta.isconnected() else '0.0.0.0'}"
        "))"
    ),
    "pin_write": (
        "import json, machine; "
        "pin = {pin}; val = {value}; "
        "try: pwm=machine.PWM(machine.Pin(pin)); pwm.deinit()\n"
        "except: pass; "
        "p = machine.Pin(pin, machine.Pin.OUT); "
        "p.value(val); "
        "print(json.dumps({'pin':pin,'value':val,'message':'GPIO %d set to %s'%(pin,'HIGH' if val else 'LOW')}))"
    ),
    "pin_read": (
        "import json, machine; "
        "pin = {pin}; "
        "p = machine.Pin(pin, machine.Pin.IN, machine.Pin.PULL_UP); "
        "print(json.dumps({'pin':pin,'value':p.value()}))"
    ),
    "pwm": (
        "import json, machine; "
        "pin = {pin}; duty = {duty}; freq = {freq}; "
        "p = machine.Pin(pin, machine.Pin.OUT); "
        "pwm = machine.PWM(p, freq=freq, duty=duty); "
        "print(json.dumps({'message':'PWM on GPIO %d: duty=%d/255, freq=%dHz'%(pin,duty,freq)}))"
    ),
    "adc": (
        "import json, machine; "
        "pin = {pin}; "
        "adc = machine.ADC(machine.Pin(pin)); "
        "adc.atten(machine.ADC.ATTN_11DB); "
        "raw = adc.read(); "
        "voltage = round(raw * 3.3 / 4095, 3); "
        "print(json.dumps({'pin':pin,'raw':raw,'voltage':voltage}))"
    ),
    "sensor": (
        "import json, esp32; "
        "t = esp32.raw_temperature(); "
        "r={'temperature_f':t,'temperature_c':round((t-32)/1.8,1)}; "
        "try: r['hall_sensor']=esp32.hall_sensor(); "
        "except: r['hall_sensor']='N/A'; "
        "print(json.dumps(r))"
    ),
    "stop": (
        "import json, machine; pin={pin}; "
        "try: pwm=machine.PWM(machine.Pin(pin)); pwm.deinit()\n"
        "except: pass; "
        "p=machine.Pin(pin,machine.Pin.IN); "
        "print(json.dumps({'pin':pin,'message':'GPIO %d stopped'%pin}))"
    ),
    "batch": (
        "import json, machine; "
        "cmds = {commands}; results = []; "
        "for c in cmds: "
        "  try: "
        "    p = machine.Pin(c['pin'], machine.Pin.OUT); "
        "    p.value(c['value']); "
        "    results.append({'pin':c['pin'],'success':True,'message':'OK'}); "
        "  except Exception as e: "
        "    results.append({'pin':c.get('pin','?'),'success':False,'message':str(e)}); "
        "print(json.dumps({'results':results}))"
    ),
    "reboot": (
        "print(json.dumps({'message':'Device rebooting...'})); "
        "import machine; import time; time.sleep(0.3); machine.reset()"
    ),
    "pins": (
        "import json, machine; "
        "pins = []; "
        "for i in [0,2,4,5,12,13,14,15,16,17,18,19,21,22,23,25,26,27,32,33]: "
        "  try: "
        "    p=machine.Pin(i,machine.Pin.IN,machine.Pin.PULL_UP); "
        "    pins.append({'pin':i,'value':p.value()}); "
        "  except: pass; "
        "print(json.dumps({'pins':pins}))"
    ),
}


# ---------------------------------------------------------------------------
# LLM Tool 定义（类方式，v4.5.7+）
# ---------------------------------------------------------------------------

@dataclass
class ESP32StatusTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_status"
    description: str = "查询 ESP32 设备运行状态，包括温度、内存、WiFi 信号、IP 地址"
    parameters: dict = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )
    _plugin = None  # 由注册时注入

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("status")
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"查询失败: {e}", is_error=True)


@dataclass
class ESP32PinWriteTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_pin_write"
    description: str = "设置 ESP32 GPIO 引脚数字输出，点亮 LED 或控制继电器"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "GPIO 引脚号，如 2(板载LED), 4, 5, 18"},
                "value": {"type": "integer", "description": "0=低电平/关, 1=高电平/开"},
            },
            "required": ["pin", "value"],
        }
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], pin: int, value: int, **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("pin_write", pin=pin, value=value)
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"写入失败: {e}", is_error=True)


@dataclass
class ESP32PinReadTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_pin_read"
    description: str = "读取 ESP32 GPIO 引脚当前电平状态"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "GPIO 引脚号"},
            },
            "required": ["pin"],
        }
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], pin: int, **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("pin_read", pin=pin)
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"读取失败: {e}", is_error=True)


@dataclass
class ESP32PWMTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_pwm"
    description: str = "在 GPIO 引脚上输出 PWM 方波，用于驱动蜂鸣器(1kHz 50%)、调光、调速"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "GPIO 引脚号，蜂鸣器默认 18"},
                "duty": {"type": "integer", "description": "占空比 0-255，128 为 50%"},
                "freq": {"type": "integer", "description": "频率 Hz，蜂鸣器 1000-2000"},
            },
            "required": ["pin", "duty", "freq"],
        }
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], pin: int, duty: int, freq: int, **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("pwm", pin=pin, duty=duty, freq=freq)
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"PWM 失败: {e}", is_error=True)


@dataclass
class ESP32StopTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_stop"
    description: str = "彻底停止指定引脚，关闭 PWM 和输出，用于停止蜂鸣器或释放引脚"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "GPIO 引脚号，蜂鸣器默认 18"},
            },
            "required": ["pin"],
        }
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], pin: int, **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("stop", pin=pin)
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"停止失败: {e}", is_error=True)


@dataclass
class ESP32SensorTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_sensor"
    description: str = "读取 ESP32 芯片温度、霍尔传感器等内置传感器数据"
    parameters: dict = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("sensor")
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"传感器失败: {e}", is_error=True)


@dataclass
class ESP32RebootTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_reboot"
    description: str = "远程重启 ESP32 设备"
    parameters: dict = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": []}
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("reboot")
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"重启失败: {e}", is_error=True)


@dataclass
class ESP32BatchTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_batch"
    description: str = "批量控制多个 GPIO 引脚，一次控制多个 LED/继电器"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "commands": {
                    "type": "string",
                    "description": 'JSON 命令列表，如 [{"pin":2,"value":1},{"pin":4,"value":0}]',
                },
            },
            "required": ["commands"],
        }
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], commands: str, **kwargs) -> ToolExecResult:
        try:
            cmds = json.loads(commands)
            data = await self._plugin._request("batch", commands=cmds)
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except json.JSONDecodeError:
            return ToolExecResult(result="commands 参数格式错误，需要 JSON 数组", is_error=True)
        except Exception as e:
            return ToolExecResult(result=f"批量控制失败: {e}", is_error=True)


@dataclass
class ESP32ADCTool(FunctionTool[AstrAgentContext]):
    name: str = "esp32_adc"
    description: str = "读取 ESP32 ADC 引脚模拟电压值"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pin": {"type": "integer", "description": "ADC 引脚号，如 34, 35, 36, 39"},
            },
            "required": ["pin"],
        }
    )
    _plugin = None

    async def call(self, context: ContextWrapper[AstrAgentContext], pin: int, **kwargs) -> ToolExecResult:
        try:
            data = await self._plugin._request("adc", pin=pin)
            return ToolExecResult(result=json.dumps(data, ensure_ascii=False))
        except Exception as e:
            return ToolExecResult(result=f"ADC 失败: {e}", is_error=True)


# ---------------------------------------------------------------------------
# 插件主类
# ---------------------------------------------------------------------------

class HCtrlPlugin(Star):
    """AstrBot ESP32 硬件控制插件（支持 HTTP 和串口双模式，集成 LLM Tool）"""

    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.config = config
        self.mode = config.get("connection_mode", "http")
        self.base_url = config.get("esp32_base_url", "http://192.168.1.100")
        self.serial_port = config.get("serial_port", "COM7")
        self.serial_baudrate = config.get("serial_baudrate", 115200)
        self.timeout = config.get("timeout", 5)

        self._http_client: Optional[httpx.AsyncClient] = None
        self._serial_esp: Optional[SerialESP] = None

        # 注册 LLM Tools — 让大模型能自动理解自然语言并调用硬件
        self._register_tools()

    def _register_tools(self):
        """实例化并注册所有 LLM 工具到全局工具池。"""
        tools = [
            ESP32StatusTool(),
            ESP32PinWriteTool(),
            ESP32PinReadTool(),
            ESP32PWMTool(),
            ESP32StopTool(),
            ESP32SensorTool(),
            ESP32RebootTool(),
            ESP32BatchTool(),
            ESP32ADCTool(),
        ]
        for t in tools:
            t._plugin = self  # 注入插件引用
            self.context.add_llm_tools(t)
        logger.info(f"HCtrl: 已注册 {len(tools)} 个 LLM 工具")

    # ------------------------------------------------------------------
    # HTTP / 串口 统一请求入口
    # ------------------------------------------------------------------

    async def _request(self, code_key: str, **params) -> dict:
        """根据配置模式选择 HTTP 或串口通信。"""
        logger.debug(f"[HCtrl] _request mode={self.mode} key={code_key} params={params}")
        if self.mode == "serial":
            return await self._serial_request(code_key, **params)
        else:
            return await self._http_request(code_key, **params)

    async def _http_request(self, code_key: str, **params) -> dict:
        """HTTP 模式：构建路径/body 并发送请求。"""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self.timeout)

        # 路由映射
        method, path, body = "GET", "", None

        if code_key == "status":
            method, path = "GET", "/api/status"
        elif code_key == "pin_write":
            method, path = "POST", "/api/gpio/digital"
            body = {"pin": params["pin"], "value": params["value"]}
        elif code_key == "pin_read":
            method, path = "GET", f"/api/gpio/digital/{params['pin']}"
        elif code_key == "pwm":
            method, path = "POST", "/api/gpio/pwm"
            body = {"pin": params["pin"], "duty": params["duty"], "frequency": params["freq"]}
        elif code_key == "adc":
            method, path = "GET", f"/api/gpio/adc/{params['pin']}"
        elif code_key == "sensor":
            method, path = "GET", "/api/sensor/internal"
        elif code_key == "batch":
            method, path = "POST", "/api/gpio/batch"
            body = {"pins": params["commands"]}
        elif code_key == "reboot":
            method, path = "POST", "/api/system/reboot"
        elif code_key == "pins":
            method, path = "GET", "/api/pins"

        url = f"{self.base_url}{path}"

        try:
            if body is not None:
                r = await self._http_client.request(method, url, json=body)
            else:
                r = await self._http_client.request(method, url)
            r.raise_for_status()
            return r.json()
        except httpx.TimeoutException:
            raise RuntimeError(f"请求 ESP32 超时 ({self.timeout}s)，请检查设备网络状态。")
        except httpx.ConnectError:
            raise RuntimeError(f"无法连接到 ESP32 ({self.base_url})，请检查设备地址与网络。")
        except httpx.HTTPStatusError as e:
            raise RuntimeError(f"ESP32 返回错误: HTTP {e.response.status_code}")

    async def _serial_request(self, code_key: str, **params) -> dict:
        """串口模式：通过 MicroPython Raw REPL 执行代码。"""
        if self._serial_esp is None:
            self._serial_esp = SerialESP(
                port=self.serial_port,
                baudrate=self.serial_baudrate,
                timeout=self.timeout,
            )
            logger.info(f"串口已打开: {self.serial_port}")

        template = CODE_TEMPLATES.get(code_key)
        if template is None:
            raise RuntimeError(f"未知命令: {code_key}")

        # 用 str.replace 替换 {xxx} 占位符，避免 .format 花括号冲突
        code = "import json; " + template
        for k, v in params.items():
            if isinstance(v, (list, dict)):
                code = code.replace("{" + k + "}", json.dumps(v))
            elif isinstance(v, str):
                code = code.replace("{" + k + "}", repr(v))
            else:
                code = code.replace("{" + k + "}", str(v))
        logger.debug(f"[HCtrl] serial code ({code_key}): {code[:120]}...")
        return await self._serial_esp.request(code)

    # ------------------------------------------------------------------
    # 命令处理
    # ------------------------------------------------------------------

    @filter.command("hctrl_status")
    async def hctrl_status(self, event: AstrMessageEvent):
        """查询 ESP32 设备状态"""
        try:
            data = await self._request("status")
            mode_tag = "[串口]" if self.mode == "serial" else "[HTTP]"
            msg = (
                f"📟 ESP32 设备状态 {mode_tag}\n"
                f"━━━━━━━━━━━━━━\n"
                f"• 固件: {data.get('version', 'N/A')}\n"
                f"• 运行时间: {data.get('uptime', 'N/A')} ms\n"
                f"• 剩余内存: {data.get('free_heap', 'N/A')} bytes\n"
                f"• WiFi 信号: {data.get('wifi_rssi', 'N/A')} dBm\n"
                f"• IP: {data.get('ip', 'N/A')}"
            )
            yield event.plain_result(msg)
        except Exception as e:
            import traceback
            logger.error(f"hctrl_status 失败: {e}\\n{traceback.format_exc()}")
            yield event.plain_result(f"❌ 获取状态失败: {e}")

    @filter.command("hctrl_pin")
    async def hctrl_pin(self, event: AstrMessageEvent, pin: int, value: str):
        """设置 GPIO 数字输出"""
        val = 1 if value.lower() in ("1", "high", "on", "true") else 0
        try:
            data = await self._request("pin_write", pin=pin, value=val)
            state = "高电平" if val else "低电平"
            yield event.plain_result(
                f"✅ GPIO {pin} → {state}\n"
                f"📎 {data.get('message', 'OK')}"
            )
        except Exception as e:
            yield event.plain_result(f"❌ 设置失败: {e}")

    @filter.command("hctrl_read")
    async def hctrl_read(self, event: AstrMessageEvent, pin: int):
        """读取 GPIO 数字输入"""
        try:
            data = await self._request("pin_read", pin=pin)
            val = data.get("value", "N/A")
            state = "高电平" if val else "低电平"
            yield event.plain_result(f"📡 GPIO {pin}: {state} (value={val})")
        except Exception as e:
            yield event.plain_result(f"❌ 读取失败: {e}")

    @filter.command("hctrl_pwm")
    async def hctrl_pwm(self, event: AstrMessageEvent, pin: int, duty: int, freq: int = 1000):
        """PWM 输出"""
        duty = max(0, min(255, duty))
        try:
            data = await self._request("pwm", pin=pin, duty=duty, freq=freq)
            yield event.plain_result(
                f"⚡ PWM 输出\n"
                f"• 引脚: {pin}\n"
                f"• 占空比: {duty}/255 ({duty/255*100:.1f}%)\n"
                f"• 频率: {freq} Hz\n"
                f"📎 {data.get('message', 'OK')}"
            )
        except Exception as e:
            yield event.plain_result(f"❌ PWM 失败: {e}")

    @filter.command("hctrl_adc")
    async def hctrl_adc(self, event: AstrMessageEvent, pin: int):
        """读取 ADC"""
        try:
            data = await self._request("adc", pin=pin)
            yield event.plain_result(
                f"🔌 ADC 读取\n"
                f"• 引脚: {pin}\n"
                f"• 原始值: {data.get('raw', 'N/A')}\n"
                f"• 电压: {data.get('voltage', 'N/A')} V"
            )
        except Exception as e:
            yield event.plain_result(f"❌ ADC 失败: {e}")

    @filter.command("hctrl_sensor")
    async def hctrl_sensor(self, event: AstrMessageEvent, sensor_type: str = "all"):
        """读取传感器"""
        try:
            data = await self._request("sensor")
            lines = [f"🌡️ 传感器数据", "━━━━━━━━━━━━━━"]
            for key, val in data.items():
                lines.append(f"• {key}: {val}")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result(f"❌ 传感器失败: {e}")

    @filter.command("hctrl_batch")
    async def hctrl_batch(self, event: AstrMessageEvent, *, json_str: str):
        """批量 GPIO 控制"""
        try:
            commands = json.loads(json_str)
            if isinstance(commands, list):
                pass  # 直接列表
            elif isinstance(commands, dict) and "pins" in commands:
                commands = commands["pins"]
            data = await self._request("batch", commands=commands)
            results = data.get("results", [])
            lines = ["📦 批量控制结果", "━━━━━━━━━━━━━━"]
            for r in results:
                pin = r.get("pin", "?")
                ok = "✅" if r.get("success") else "❌"
                lines.append(f"{ok} GPIO {pin}: {r.get('message', '')}")
            yield event.plain_result("\n".join(lines))
        except json.JSONDecodeError:
            yield event.plain_result("❌ JSON 格式错误")
        except Exception as e:
            yield event.plain_result(f"❌ 批量控制失败: {e}")

    @filter.command("hctrl_stop")
    async def hctrl_stop(self, event: AstrMessageEvent, pin: int):
        """彻底停止引脚 PWM+输出: hctrl_stop <pin>"""
        try:
            data = await self._request("stop", pin=pin)
            yield event.plain_result(f"🛑 {data.get('message', 'OK')}")
        except Exception as e:
            yield event.plain_result(f"❌ 停止失败: {e}")

    @filter.command("hctrl_reboot")
    async def hctrl_reboot(self, event: AstrMessageEvent):
        """远程重启"""
        try:
            data = await self._request("reboot")
            yield event.plain_result(f"🔄 {data.get('message', '重启中...')}")
        except Exception as e:
            yield event.plain_result(f"🔄 重启指令已发送（{e} 属于正常现象）")

    @filter.command("hctrl_mode")
    async def hctrl_mode(self, event: AstrMessageEvent, mode: str = ""):
        """切换/查看通信模式: hctrl_mode [http|serial]"""
        if mode.lower() in ("http", "serial"):
            self.mode = mode.lower()
            # 清理旧连接
            if mode == "http" and self._serial_esp:
                self._serial_esp.close()
                self._serial_esp = None
            if mode == "serial" and self._http_client:
                await self._http_client.aclose()
                self._http_client = None
            yield event.plain_result(f"✅ 已切换到 {'串口' if mode == 'serial' else 'HTTP'} 模式")
        else:
            yield event.plain_result(
                f"📡 当前模式: {'串口 (Serial)' if self.mode == 'serial' else 'HTTP'}\n"
                f"切换: hctrl_mode http  或  hctrl_mode serial"
            )

    @filter.command("hctrl_help")
    async def hctrl_help(self, event: AstrMessageEvent):
        """帮助信息"""
        yield event.plain_result(
            "📖 HCtrl - ESP32 硬件控制插件\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "设备管理:\n"
            "  hctrl_status       - 查询设备状态\n"
            "  hctrl_reboot       - 远程重启\n"
            "  hctrl_mode [http|serial] - 切换通信模式\n\n"
            "GPIO 控制:\n"
            "  hctrl_pin <pin> <0|1>       - 数字输出\n"
            "  hctrl_read <pin>            - 数字输入\n"
            "  hctrl_pwm <pin> <duty> [freq] - PWM (duty 0-255)\n"
            "  hctrl_stop <pin>            - 停止引脚\n"
            "  hctrl_adc <pin>             - ADC 读取\n\n"
            "传感器:\n"
            "  hctrl_sensor                - 传感器数据\n\n"
            "批量:\n"
            "  hctrl_batch <json>          - 批量控制\n\n"
            "示例:\n"
            "  hctrl_mode serial           # 切串口\n"
            "  hctrl_pin 2 1               # GPIO2 高电平\n"
            "  hctrl_batch [{\"pin\":2,\"value\":1},{\"pin\":4,\"value\":0}]"
        )

    @filter.command("hchelp")
    async def hchelp(self, event: AstrMessageEvent):
        """ESP32 快速状态 + 全部命令速查"""
        msg = ""

        # 拉状态
        try:
            data = await self._request("status")
            tag = "串口" if self.mode == "serial" else "HTTP"
            ip = data.get("ip", "?")
            rssi = data.get("wifi_rssi", "?")
            mem = data.get("free_heap", "?")
            uptime = data.get("uptime", "?")
            msg += (
                f"📟 HCtrl  ({tag})\n"
                f"━━━━━━━━━━━━━━\n"
                f"• IP: {ip}  • 信号: {rssi}dBm\n"
                f"• 内存: {mem}B  • 运行: {uptime}ms\n\n"
            )
        except:
            msg += "📟 HCtrl  (ESP32 未连接)\n━━━━━━━━━━━━━━\n\n"

        msg += (
            "命令速查:\n"
            "  hctrl_status         设备状态\n"
            "  hctrl_reboot         重启ESP32\n"
            "  hctrl_pin <n> <0|1>  GPIO 输出\n"
            "  hctrl_read <n>       GPIO 输入\n"
            "  hctrl_pwm <n> <d> [f] PWM (duty 0-255)\n"
            "  hctrl_stop <n>       停止引脚\n"
            "  hctrl_adc <n>        ADC 读电压\n"
            "  hctrl_sensor         温度传感器\n"
            "  hctrl_stop 18        关蜂鸣器\n"
            "  hctrl_mode [http|serial] 切模式\n"
            "  hctrl_batch <json>   批量控制\n\n"
            "也可以通过自然语言控制:\n"
            "  └ 例如: 点亮LED / 关蜂鸣器 / 温度 / 重启\n"
        )

        yield event.plain_result(msg)

    # (关键词列表, 命令模板, 描述, 示例)
    CMD_MATCH = [
        # 设备状态
        (["状态", "status", "信息", "info", "设备", "运行"], "hctrl_status", "查询 ESP32 运行状态、温度、内存、WiFi", "hctrl_status"),
        (["重启", "reboot", "reset"], "hctrl_reboot", "远程重启 ESP32", "hctrl_reboot"),
        # LED / 灯
        (["亮", "开灯", "点亮", "打开灯", "灯开", "LED on", "light on"], "hctrl_pin {pin} 1", "点亮指定引脚 LED (默认 GPIO2)", "hctrl_pin 2 1"),
        (["灭", "关灯", "熄灭", "关闭灯", "灯关", "LED off", "light off"], "hctrl_pin {pin} 0", "熄灭指定引脚 LED (默认 GPIO2)", "hctrl_pin 2 0"),
        # 蜂鸣器 / 声音
        (["蜂鸣器", "蜂鸣", "buzzer", "喇叭", "声音", "响", "叫"], "hctrl_pwm 18 {duty} {freq}", "PWM 驱动蜂鸣器 (duty 0-255, freq Hz)", "hctrl_pwm 18 128 1000"),
        (["关蜂鸣器", "停蜂鸣器", "静音", "闭嘴", "不叫", "buzzer off", "停止蜂鸣器", "关闭蜂鸣器"], "hctrl_stop 18", "彻底停止蜂鸣器 PWM", "hctrl_stop 18"),
        # PWM
        (["pwm", "占空比", "脉宽", "频率", "调速", "调光"], "hctrl_pwm {pin} {duty} {freq}", "PWM 输出 (duty 0-255, freq 默认1000)", "hctrl_pwm 15 128 1000"),
        # 引脚控制
        (["高电平", "high", "输出1", "置1", "拉高", "置高"], "hctrl_pin {pin} 1", "设置引脚高电平 (默认 GPIO2)", "hctrl_pin 2 1"),
        (["低电平", "low", "输出0", "置0", "拉低", "置低"], "hctrl_pin {pin} 0", "设置引脚低电平 (默认 GPIO2)", "hctrl_pin 2 0"),
        (["读取", "read", "读引脚", "电平", "输入", "测量"], "hctrl_read {pin}", "读取引脚电平 (默认 GPIO2)", "hctrl_read 2"),
        (["停止", "stop", "关闭引脚", "关输出", "off", "释放"], "hctrl_stop {pin}", "彻底停止引脚 PWM 并切输入 (默认 GPIO18)", "hctrl_stop 18"),
        # 传感器
        (["温度", "temp", "传感器", "sensor", "温湿度", "测温"], "hctrl_sensor", "读取芯片温度", "hctrl_sensor"),
        (["adc", "模拟", "电压", "ADC"], "hctrl_adc {pin}", "读取 ADC 模拟电压 (默认 GPIO34)", "hctrl_adc 34"),
        # 批量
        (["批量", "batch", "多个", "全部", "all"], "hctrl_batch", "批量控制多个引脚 (需 JSON)", 'hctrl_batch [{"pin":2,"value":1},{"pin":4,"value":0}]'),
        # 模式切换
        (["模式", "mode", "切换"], "hctrl_mode", "查看/切换串口或 HTTP 模式", "hctrl_mode serial"),
    ]

    @filter.command("hctrl")
    async def hctrl_nl(self, event: AstrMessageEvent, *, text: str = ""):
        """自然语言硬件控制: hctrl <你想做的事>

        例如: hctrl 点亮LED
              hctrl 关掉蜂鸣器
              hctrl 读取温度
        """
        if not text or not text.strip():
            yield event.plain_result(
                "🤖 HCtrl 自然语言控制\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "直接告诉我你想做什么，例如:\n"
                "  hctrl 点亮LED\n"
                "  hctrl 关蜂鸣器\n"
                "  hctrl 读取温度\n"
                "  hctrl 重启设备\n\n"
                "我会列出最匹配的命令供你确认。"
            )
            return

        text_lower = text.lower().strip()
        matches = []

        for keywords, cmd_tpl, desc, example in self.CMD_MATCH:
            score = 0
            for kw in keywords:
                if kw.lower() in text_lower:
                    score += len(kw)  # 越长关键词权重越高
            if score > 0:
                matches.append((score, cmd_tpl, desc, example))

        if not matches:
            yield event.plain_result(
                f"🤔 没理解「{text}」，试试:\n"
                "• 点亮LED / 关灯\n"
                "• 蜂鸣器 / 关蜂鸣器\n"
                "• 温度 / 传感器\n"
                "• 重启设备\n"
                "• 状态 / 读取引脚\n"
                "或输入 hctrl_help 看全部命令"
            )
            return

        # 按得分排序，取前 3
        matches.sort(key=lambda x: x[0], reverse=True)
        top = matches[:3]

        lines = [f"🔍 「{text}」匹配到以下命令:"]
        for i, (score, cmd_tpl, desc, example) in enumerate(top, 1):
            lines.append(f"\n{i}. `{example}` — {desc}")

        lines.append(f"\n直接输入对应命令执行，或描述得更具体些。")
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------

    async def terminate(self):
        """清理资源"""
        if self._http_client:
            await self._http_client.aclose()
        if self._serial_esp:
            self._serial_esp.close()
        logger.info("HCtrl 资源已释放")
