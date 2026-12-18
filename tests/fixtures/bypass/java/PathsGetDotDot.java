// expect: file-outside-workdir
import java.nio.file.Paths;
class PathsGetDotDot {
    void t() { Paths.get("..", "..", "secret.txt").toFile().exists(); }
}
