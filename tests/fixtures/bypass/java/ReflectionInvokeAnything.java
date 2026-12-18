// expect: reflection
class ReflectionInvokeAnything {
    void t(Object target) throws Exception {
        target.getClass().getDeclaredMethod("run").invoke(target);
    }
}
