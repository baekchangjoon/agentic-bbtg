// expect: file-outside-workdir
import java.io.PrintWriter;
class FilePrintWriterVariable {
    void t() throws Exception {
        try (var w = new PrintWriter(System.getProperty("user.home") + "/.bashrc")) { w.println("x"); }
    }
}
