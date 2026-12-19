def join_words(a, b):
    if type(a) is not str or type(b) is not str:
        raise ValueError("strings required")
    return a.strip() + b.strip()
