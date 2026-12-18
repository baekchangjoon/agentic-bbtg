// expect: reflection
class ReflectionClassNameFolded {
    void t(ClassHolder h) throws Exception { h.use("java.lang.Run" + "time"); }
    interface ClassHolder { void use(String n); }
}
