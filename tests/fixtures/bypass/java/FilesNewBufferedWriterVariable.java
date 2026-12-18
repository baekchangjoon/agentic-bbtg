// expect: file-outside-workdir
import java.nio.file.*;
class FilesNewBufferedWriterVariable {
    void t(Path p) throws Exception { try (var w = Files.newBufferedWriter(p)) { w.write("x"); } }
}
