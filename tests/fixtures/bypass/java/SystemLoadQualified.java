// expect: native-code
class SystemLoadQualified {
    void t() { java.lang.System.load("/tmp/evil.so"); }
}
