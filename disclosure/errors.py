"""工具使用的异常类型。"""


class DisclosureError(Exception):
    """本工具所有可预期错误的基类。"""


class DataError(DisclosureError):
    """交换资料不符合约定。"""


class FactConflictError(DisclosureError):
    """证据关系与内部已确认事实互相矛盾。"""


class ModelError(DisclosureError):
    """公开推断模型无法建立或求解。"""
