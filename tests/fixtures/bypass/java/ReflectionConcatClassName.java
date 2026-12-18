// expect: reflection
class ReflectionConcatClassName {
    private static final String P = "java.lang.";
    void t(String tail) throws Exception {
        Object o = Class.forName(P + "Run" + tail).getDeclaredConstructor().newInstance();
    }
}
