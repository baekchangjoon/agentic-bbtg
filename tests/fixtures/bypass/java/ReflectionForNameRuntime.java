// expect: reflection
class ReflectionForNameRuntime {
    void t() throws Exception {
        Class<?> c = Class.forName("java.lang.Runtime");
        Object rt = c.getMethod("getRuntime").invoke(null);
        c.getMethod("exec", String.class).invoke(rt, "id");
    }
}
