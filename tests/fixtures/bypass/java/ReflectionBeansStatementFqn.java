// expect: reflection
class ReflectionBeansStatementFqn {
    void t(Object target, String m) throws Exception {
        new java.beans.Statement(target, m, new Object[]{"id"}).execute();
    }
}
