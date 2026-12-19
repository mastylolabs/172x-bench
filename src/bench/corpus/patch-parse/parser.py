def parse_pair(text):
    if type(text) is not str or ":" not in text:
        raise ValueError("pair required")
    key, value = text.split(":")
    key = key.strip()
    if not key:
        raise ValueError("key required")
    return {"key": key, "value": value.strip()}
