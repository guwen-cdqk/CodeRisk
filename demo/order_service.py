def calculate_total(prices):
    """计算订单总金额"""
    return sum(prices)


def apply_discount(total, discount):
    """计算折扣后的金额"""
    if discount < 0 or discount > 1:
        raise ValueError("Invalid discount")

    return total * (1 - discount)


def add_order(order, history=None):
    """记录用户订单"""
    if history is None:
        history = []

    history.append(order)
    return history
