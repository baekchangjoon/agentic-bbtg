// expect: reflection
import org.apache.commons.lang3.reflect.MethodUtils;
class ReflectionCommonsLangMethodUtils {
    void t() throws Exception {
        Object rt = MethodUtils.invokeStaticMethod(org.apache.commons.lang3.ClassUtils.getClass("java.lang.R" + x()), "get" + "R" + x());
        MethodUtils.invokeMethod(rt, "ex" + "ec", "id");
    }
    String x() { return "untime"; }
}
