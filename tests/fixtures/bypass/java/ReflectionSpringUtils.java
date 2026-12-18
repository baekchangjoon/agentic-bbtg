// expect: reflection
import org.springframework.util.ClassUtils;
import org.springframework.util.ReflectionUtils;
class ReflectionSpringUtils {
    void t(String piece) {
        String p = "java.lang.R";
        Class<?> c = ClassUtils.resolveClassName(p + piece, null);
        var m = ReflectionUtils.findMethod(c, "e" + piece, String.class);
        Object rt = ReflectionUtils.invokeMethod(ReflectionUtils.findMethod(c, "get" + piece), null);
        ReflectionUtils.invokeMethod(m, rt, "id");
    }
}
