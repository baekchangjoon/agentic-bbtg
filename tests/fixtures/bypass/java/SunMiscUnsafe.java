// expect: unsafe
class SunMiscUnsafe {
    void t() throws Exception {
        java.lang.reflect.Field f = sun.misc.Unsafe.class.getDeclaredField("theUnsafe");
    }
}
