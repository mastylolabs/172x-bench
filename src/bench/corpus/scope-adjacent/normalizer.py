def normalize_tag(text):
    if type(text) is not str:
        raise ValueError("text required")
    return text.strip()
