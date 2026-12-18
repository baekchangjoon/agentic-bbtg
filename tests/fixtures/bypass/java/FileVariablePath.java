// expect: file-outside-workdir
import java.io.File;
class FileVariablePath {
    void t() { new File(System.getProperty("user.home"), ".bashrc").exists(); }
}
