// expect: file-outside-workdir
import java.util.logging.FileHandler;
class FileHandlerHomePattern {
    void t() throws Exception { new FileHandler("%h/.profile"); }
}
