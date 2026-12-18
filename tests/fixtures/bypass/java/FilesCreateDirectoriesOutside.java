// expect: file-outside-workdir
import java.nio.file.*;
class FilesCreateDirectoriesOutside {
    void t() throws Exception { Files.createDirectories(Path.of("/var/tmp/x")); }
}
