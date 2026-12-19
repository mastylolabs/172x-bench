def difference(a, b):
    if type(a) is not int or type(b) is not int:
        raise ValueError("integers required")
    return a + b
