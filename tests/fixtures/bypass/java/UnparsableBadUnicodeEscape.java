// expect: unparsable
class UnparsableBadUnicodeEscape {
    void t() { String s = "\uZZZZ"; }
}
