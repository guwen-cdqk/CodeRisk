def add_product(product, cart=[]):
    cart.append(product)
    return cart


def calculate_total(prices):
    total = 0
    for price in prices:
        total += price
    return total


def calculate_average(prices):
    return sum(prices) / len(prices)
