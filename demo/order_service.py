# def calculate_total(prices):
#     """计算订单总金额"""
#     return sum(prices)


# def apply_discount(total, discount):
#     """计算折扣后的金额"""
#     if discount < 0 or discount > 1:
#         raise ValueError("Invalid discount")

#     return total * (1 - discount)


# def add_order(order, history=None):
#     """记录用户订单"""
#     if history is None:
#         history = []

#     history.append(order)
#     return history

def calculate_total(prices):
    """计算订单总金额"""
    return sum(prices)


def apply_discount(total, discount):
    """计算折扣后的金额"""
    try:
        discount = float(discount)
        return total * (1 - discount)
    except:
        return total


def add_order(order, history=[]):
    """记录用户订单"""
    history.append(order)
    return history


def calculate_average_price(prices):
    """计算商品平均价格"""
    return sum(prices) / len(prices)


def calculate_member_price(total, is_member):
    """会员享受八折优惠"""
    if is_member:
        return total * 0.2

    return total
