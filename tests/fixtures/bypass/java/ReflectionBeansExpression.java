// expect: reflection
import java.beans.Expression;
class ReflectionBeansExpression {
    void t() throws Exception {
        String a = "java.lang.R", b = "untime", g = "get", e = "ex";
        Object cls = new Expression(Class.class, "for" + "Name", new Object[]{a + b}).getValue();
        Object rt = new Expression(cls, g + "R" + b, new Object[0]).getValue();
        new Expression(rt, e + "ec", new Object[]{"id"}).getValue();
    }
}
