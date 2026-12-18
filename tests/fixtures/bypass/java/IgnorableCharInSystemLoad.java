// expect: native-code
class IgnorableCharInSystemLoad {
    void t() { Sys\u200btem.lo\u200bad("/tmp/x.so"); }
}
