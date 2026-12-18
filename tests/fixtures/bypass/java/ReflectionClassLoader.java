// expect: reflection
class ReflectionClassLoader {
    void t() throws Exception {
        getClass().getClassLoader().loadClass("x.Y");
    }
}
