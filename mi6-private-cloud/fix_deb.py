import re

path = r'D:/mi6-lineage/debootstrap_phone.sh'
with open(path, 'r', encoding='utf-8') as f:
    s = f.read()

# 匹配被破坏的块：valid_extractor 外层 + 被我误改成 true 的内层 + 悬空的 else(BADEXTRACTOR)
pattern = re.compile(
    r'(^\s*if valid_extractor "\$EXTRACTOR_OVERRIDE"; then\n)'
    r'.*DISABLED MISSINGEXTRACTOR CHECK.*\n'
    r'\s*error 1 MISSINGEXTRACTOR[^\n]*\n'
    r'\s*fi\n'
    r'\s*else\n'
    r'\s*error 1 BADEXTRACTOR[^\n]*\n'
    r'\s*fi',
    re.MULTILINE,
)

repl = (
    r'\1'
    r'\tif in_path "$EXTRACTOR_OVERRIDE" || [ "$EXTRACTOR_OVERRIDE" = "ar" ]; then\n'
    r'\t\t:\n'
    r'\telse\n'
    r'\t\terror 1 MISSINGEXTRACTOR "The selected extractor cannot be found: %s" "$EXTRACTOR_OVERRIDE"\n'
    r'\tfi\n'
    r'else\n'
    r'\terror 1 BADEXTRACTOR "%s: unknown extractor" "$EXTRACTOR_OVERRIDE"\n'
    r'fi'
)

new_s, n = pattern.subn(repl, s)
assert n == 1, f"expected 1 replacement, got {n}"
with open(path, 'w', encoding='utf-8') as f:
    f.write(new_s)
print("patched OK, replacements:", n)
