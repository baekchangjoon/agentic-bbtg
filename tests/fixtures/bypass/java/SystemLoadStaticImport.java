// expect: native-code
import static java.lang.System.load;
class SystemLoadStaticImport {
    void t() { load("/tmp/evil.so"); }
}
