"""Linux CEC uAPI (include/uapi/linux/cec.h) through ctypes: structs, ioctl numbers, constants.

Only what this daemon needs. Layouts follow the kernel header; tests/test_uapi.py checks the sizes.
"""

import ctypes

CEC_MAX_MSG_SIZE = 16
CEC_MAX_LOG_ADDRS = 4
CEC_PHYS_ADDR_INVALID = 0xFFFF


class CecMsg(ctypes.Structure):
    _fields_ = [
        ("tx_ts", ctypes.c_uint64),
        ("rx_ts", ctypes.c_uint64),
        ("len", ctypes.c_uint32),
        ("timeout", ctypes.c_uint32),
        ("sequence", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("msg", ctypes.c_uint8 * CEC_MAX_MSG_SIZE),
        ("reply", ctypes.c_uint8),
        ("rx_status", ctypes.c_uint8),
        ("tx_status", ctypes.c_uint8),
        ("tx_arb_lost_cnt", ctypes.c_uint8),
        ("tx_nack_cnt", ctypes.c_uint8),
        ("tx_low_drive_cnt", ctypes.c_uint8),
        ("tx_error_cnt", ctypes.c_uint8),
    ]


class CecCaps(ctypes.Structure):
    _fields_ = [
        ("driver", ctypes.c_char * 32),
        ("name", ctypes.c_char * 32),
        ("available_log_addrs", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
    ]


class CecLogAddrs(ctypes.Structure):
    _fields_ = [
        ("log_addr", ctypes.c_uint8 * CEC_MAX_LOG_ADDRS),
        ("log_addr_mask", ctypes.c_uint16),
        ("cec_version", ctypes.c_uint8),
        ("num_log_addrs", ctypes.c_uint8),
        ("vendor_id", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("osd_name", ctypes.c_char * 15),
        ("primary_device_type", ctypes.c_uint8 * CEC_MAX_LOG_ADDRS),
        ("log_addr_type", ctypes.c_uint8 * CEC_MAX_LOG_ADDRS),
        ("all_device_types", ctypes.c_uint8 * CEC_MAX_LOG_ADDRS),
        ("features", (ctypes.c_uint8 * 12) * CEC_MAX_LOG_ADDRS),
    ]


class CecEventStateChange(ctypes.Structure):
    _fields_ = [
        ("phys_addr", ctypes.c_uint16),
        ("log_addr_mask", ctypes.c_uint16),
        ("have_conn_info", ctypes.c_uint16),
    ]


class CecEventLostMsgs(ctypes.Structure):
    _fields_ = [("lost_msgs", ctypes.c_uint32)]


class _CecEventU(ctypes.Union):
    _fields_ = [
        ("state_change", CecEventStateChange),
        ("lost_msgs", CecEventLostMsgs),
        ("raw", ctypes.c_uint32 * 16),
    ]


class CecEvent(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("ts", ctypes.c_uint64),
        ("event", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("u", _CecEventU),
    ]


# asm-generic/ioctl.h
_IOC_NONE, _IOC_WRITE, _IOC_READ = 0, 1, 2


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("a") << 8) | nr


CEC_ADAP_G_CAPS = _ioc(_IOC_READ | _IOC_WRITE, 0, ctypes.sizeof(CecCaps))
CEC_ADAP_G_PHYS_ADDR = _ioc(_IOC_READ, 1, 2)
CEC_ADAP_G_LOG_ADDRS = _ioc(_IOC_READ, 3, ctypes.sizeof(CecLogAddrs))
CEC_ADAP_S_LOG_ADDRS = _ioc(_IOC_READ | _IOC_WRITE, 4, ctypes.sizeof(CecLogAddrs))
CEC_TRANSMIT = _ioc(_IOC_READ | _IOC_WRITE, 5, ctypes.sizeof(CecMsg))
CEC_RECEIVE = _ioc(_IOC_READ | _IOC_WRITE, 6, ctypes.sizeof(CecMsg))
CEC_DQEVENT = _ioc(_IOC_READ | _IOC_WRITE, 7, ctypes.sizeof(CecEvent))
CEC_G_MODE = _ioc(_IOC_READ, 8, 4)
CEC_S_MODE = _ioc(_IOC_WRITE, 9, 4)

# Modes
CEC_MODE_INITIATOR = 0x1
CEC_MODE_EXCL_INITIATOR = 0x2
CEC_MODE_FOLLOWER = 0x1 << 4
CEC_MODE_EXCL_FOLLOWER = 0x2 << 4

# Capabilities
CEC_CAP_PHYS_ADDR = 1 << 0
CEC_CAP_LOG_ADDRS = 1 << 1
CEC_CAP_TRANSMIT = 1 << 2

# tx/rx status
CEC_TX_STATUS_OK = 1 << 0
CEC_TX_STATUS_ARB_LOST = 1 << 1
CEC_TX_STATUS_NACK = 1 << 2
CEC_TX_STATUS_LOW_DRIVE = 1 << 3
CEC_TX_STATUS_ERROR = 1 << 4
CEC_TX_STATUS_MAX_RETRIES = 1 << 5
CEC_TX_STATUS_ABORTED = 1 << 6
CEC_TX_STATUS_TIMEOUT = 1 << 7
CEC_RX_STATUS_OK = 1 << 0
CEC_RX_STATUS_TIMEOUT = 1 << 1
CEC_RX_STATUS_FEATURE_ABORT = 1 << 2

# Events
CEC_EVENT_STATE_CHANGE = 1
CEC_EVENT_LOST_MSGS = 2
CEC_EVENT_FL_INITIAL_STATE = 1 << 0

# Logical addresses
CEC_LOG_ADDR_INVALID = 0xFF
CEC_LOG_ADDR_TV = 0
CEC_LOG_ADDR_PLAYBACK_1 = 4
CEC_LOG_ADDR_AUDIOSYSTEM = 5
CEC_LOG_ADDR_BROADCAST = 15

CEC_LOG_ADDR_TYPE_PLAYBACK = 3
CEC_LOG_ADDR_TYPE_AUDIOSYSTEM = 4

CEC_OP_PRIM_DEVTYPE_PLAYBACK = 4
CEC_OP_PRIM_DEVTYPE_AUDIOSYSTEM = 5
CEC_OP_ALL_DEVTYPE_PLAYBACK = 0x10
CEC_OP_ALL_DEVTYPE_AUDIOSYSTEM = 0x08

CEC_OP_CEC_VERSION_1_4 = 5
CEC_OP_CEC_VERSION_2_0 = 6

CEC_OP_FEAT_RC_TV_PROFILE_NONE = 0x00
CEC_OP_FEAT_DEV_SOURCE_HAS_ARC_RX = 0x02


def tx_status_str(st: int) -> str:
    names = [
        (CEC_TX_STATUS_OK, "OK"),
        (CEC_TX_STATUS_ARB_LOST, "ARB_LOST"),
        (CEC_TX_STATUS_NACK, "NACK"),
        (CEC_TX_STATUS_LOW_DRIVE, "LOW_DRIVE"),
        (CEC_TX_STATUS_ERROR, "ERROR"),
        (CEC_TX_STATUS_MAX_RETRIES, "MAX_RETRIES"),
        (CEC_TX_STATUS_ABORTED, "ABORTED"),
        (CEC_TX_STATUS_TIMEOUT, "TIMEOUT"),
    ]
    return "|".join(n for b, n in names if st & b) or "0"
