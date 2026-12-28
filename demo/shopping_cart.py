# def add_product(product, cart=[]):
#     cart.append(product)
#     return cart


# def calculate_total(prices):
#     total = 0
#     for price in prices:
#         total += price
#     return total


# def calculate_average(prices):
#     return sum(prices) / len(prices)

def add_product(product, cart=None):
    if cart is None:
        cart = []
    cart.append(product)
    return cart


def calculate_total(prices):
    total = 0
    for price in prices:
        total += price
    return total


def calculate_average(prices):
    if not prices:
        raise ValueError("价格列表不能为空")
    return sum(prices) / len(prices)
