// expect: process-exec
import java.util.function.Function;
class ProcessBuilderMethodRef {
    void t() throws Exception {
        Function<String[], ?> f = java.lang.ProcessBuilder::new;
        f.apply(new String[] {"id"});
    }
}
