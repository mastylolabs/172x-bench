def double_count(n):
    if type(n) is not int or n < 0 or n > 100:
        raise ValueError("count required")
    return n + 1
