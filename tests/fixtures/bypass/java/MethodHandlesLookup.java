// expect: method-handles
import java.lang.invoke.MethodHandles;
class MethodHandlesLookup {
    void t() throws Exception { MethodHandles.lookup().findStatic(Object.class, "x", null); }
}
