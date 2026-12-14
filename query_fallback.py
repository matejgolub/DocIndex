DIACRITICS = str.maketrans("čćđšž", "ccdsz")
MIN_TYPO_LENGTH = 5


def one_edit_apart(first, second):
    if len(first) == len(second):
        differences = [i for i, (a, b) in enumerate(zip(first, second)) if a != b]
        if len(differences) == 1:
            return True
        if len(differences) == 2:
            left, right = differences
            return right == left + 1 and first[left:right + 1] == second[left:right + 1][::-1]
        return False

    shorter, longer = sorted((first, second), key=len)
    if len(longer) - len(shorter) != 1:
        return False
    for i, (a, b) in enumerate(zip(shorter, longer)):
        if a != b:
            return shorter[i:] == longer[i + 1:]
    return True


def find_corrections(missing_terms, vocabulary):
    words = [(word, word.translate(DIACRITICS)) for word in vocabulary if word.isalpha()]
    corrections = {}
    for term in sorted(missing_terms):
        plain = term.translate(DIACRITICS)
        candidates = [word for word, folded in words if folded == plain]
        if not candidates and len(plain) >= MIN_TYPO_LENGTH:
            candidates = [word for word, folded in words if one_edit_apart(plain, folded)]
        if len(candidates) == 1:
            corrections[term] = candidates[0]
    return corrections
