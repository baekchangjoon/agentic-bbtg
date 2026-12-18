// expect: file-outside-workdir
import java.nio.file.Paths;
import java.util.stream.Stream;
class PathsMethodRef {
    void t() { Stream.of("/etc/passwd").map(Paths::get).forEach(p -> p.toFile().exists()); }
}
