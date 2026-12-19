def clip_level(value):
    if type(value) is not int:
        raise ValueError("integer required")
    return min(9, max(0, value))
