// expect: file-outside-workdir
import java.nio.file.*;
class FilesMoveOutside {
    void t() throws Exception { Files.move(Path.of("target/a"), Path.of("../a")); }
}
