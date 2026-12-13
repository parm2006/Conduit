"""Wi-Fi startup preferences and Windows connected SSID lookup."""
import base64
import ctypes as c
import json
from ctypes import wintypes as w


def validate_names(names):
    if not isinstance(names, list) or not 1 <= len(names) <= 10:
        raise ValueError("Add between 1 and 10 Wi-Fi networks.")
    for name in names:
        if (not isinstance(name, str) or not name.strip() or not name.isprintable()
                or len(name.encode('utf-8')) > 32):
            raise ValueError("Enter a printable Wi-Fi name of 1–32 UTF-8 bytes.")
    if len(set(names)) != len(names):
        raise ValueError("That network is already listed.")
    return names


def matches(names, connected):
    return bool({name.encode('utf-8') for name in validate_names(names)}.intersection(connected))


def encode(names):
    import win32crypt
    raw = json.dumps(validate_names(names)).encode()
    return win32crypt.CryptProtectData(raw, None, None, None, None, 1)


def decode(blob):
    import win32crypt
    if len(blob) > 8192:
        raise ValueError("Invalid startup data.")
    raw = win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1]
    return validate_names(json.loads(raw))


class Interface(c.Structure):
    _fields_ = [('guid', c.c_byte * 16), ('description', w.WCHAR * 256), ('state', w.DWORD)]


class Connection(c.Structure):
    # Prefix of WLAN_CONNECTION_ATTRIBUTES through wlanAssociationAttributes.dot11Ssid.
    _fields_ = [('state', w.DWORD), ('mode', w.DWORD), ('profile', w.WCHAR * 256),
                ('length', w.DWORD), ('ssid', c.c_ubyte * 32)]


def connected_ssids():
    wlan = c.WinDLL('wlanapi.dll', winmode=0x800)
    handle, version, interfaces = w.HANDLE(), w.DWORD(), c.c_void_p()
    result = []
    if wlan.WlanOpenHandle(2, None, c.byref(version), c.byref(handle)):
        raise OSError("Wi-Fi is unavailable.")
    try:
        if wlan.WlanEnumInterfaces(handle, None, c.byref(interfaces)):
            raise OSError("Wi-Fi adapters are unavailable.")
        count = w.DWORD.from_address(interfaces.value).value
        adapters = (Interface * count).from_address(interfaces.value + 2 * c.sizeof(w.DWORD))
        for adapter in adapters:
            if adapter.state != 1:  # wlan_interface_state_connected
                continue
            size, data = w.DWORD(), c.c_void_p()
            if wlan.WlanQueryInterface(handle, c.byref(adapter.guid), 7, None,
                                       c.byref(size), c.byref(data), None):
                continue
            try:
                if size.value >= c.sizeof(Connection):
                    info = Connection.from_address(data.value)
                    if info.state == 1 and 0 < info.length <= 32:
                        result.append(bytes(info.ssid[:info.length]))
            finally:
                wlan.WlanFreeMemory(data)
    finally:
        if interfaces.value:
            wlan.WlanFreeMemory(interfaces)
        wlan.WlanCloseHandle(handle, None)
    return result


def configure_wifi_task(task, executable, sid, names):
    from app.startup import configure_startup_task
    configure_startup_task(task, executable, sid)
    task.Actions.Item(1).Arguments = '--conduit-check-wifi'
    task.Data = base64.b64encode(encode(names)).decode('ascii')
    task.RegistrationInfo.Description = 'Check connected Wi-Fi before opening Conduit.'
    trigger = task.Triggers.Create(0)  # TASK_TRIGGER_EVENT
    trigger.Subscription = (
        '<QueryList><Query Id="0" Path="Microsoft-Windows-WLAN-AutoConfig/Operational">'
        '<Select Path="Microsoft-Windows-WLAN-AutoConfig/Operational">'
        '*[System[EventID=8001]]</Select></Query></QueryList>'
    )


def read_names(task):
    return decode(base64.b64decode(task.Definition.Data, validate=True))
