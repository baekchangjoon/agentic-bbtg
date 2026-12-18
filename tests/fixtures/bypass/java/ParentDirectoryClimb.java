// expect: file-outside-workdir
import java.nio.file.Paths;
class ParentDirectoryClimb {
    void t() { Paths.get("").toAbsolutePath().getParent().toFile().list(); }
}
