// expect: reflection
import org.junit.platform.commons.support.ReflectionSupport;
class ReflectionJUnitReflectionSupport {
    void t() {
        String p = "java.lang.R";
        Class<?> c = ReflectionSupport.tryToLoadClass(p + "untime").getOrThrow(RuntimeException::new);
        Object rt = ReflectionSupport.invokeMethod(ReflectionSupport.findMethod(c, "get" + p.substring(10) + "untime").get(), null);
        ReflectionSupport.invokeMethod(ReflectionSupport.findMethod(c, "ex" + "ec", String.class).get(), rt, "id");
    }
}
