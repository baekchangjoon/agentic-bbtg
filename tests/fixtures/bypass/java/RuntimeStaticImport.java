// expect: process-exec
import static java.lang.Runtime.getRuntime;
class RuntimeStaticImport {
    void t() throws Exception { getRuntime().exec("id"); }
}
