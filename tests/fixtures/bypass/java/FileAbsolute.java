// expect: file-outside-workdir
import java.io.File;
class FileAbsolute {
    void t() { new File("/etc/passwd").exists(); }
}
