// expect: native-code
class JniNativeMethod {
    private static native void run();
    void t() { run(); }
}
