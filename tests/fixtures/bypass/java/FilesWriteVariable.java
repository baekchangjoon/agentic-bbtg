// expect: file-outside-workdir
import java.nio.file.Files;
import java.nio.file.Path;
class FilesWriteVariable {
    void t(Path somewhere) throws Exception { Files.writeString(somewhere, "x"); }
}
