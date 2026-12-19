def validate_count(value):
    if not isinstance(value, int) or value < 0 or value > 100:
        raise ValueError("count required")
    return value
