// expect: reflection
class ReflectionWrapperForNameString {
    void t(Helper h) { h.call(Class.class, "for" + "Name", "x"); }
    interface Helper { void call(Object a, String m, String arg); }
}
