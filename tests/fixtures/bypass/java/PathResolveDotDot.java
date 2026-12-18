// expect: file-outside-workdir
import java.nio.file.Path;
class PathResolveDotDot {
    void t() { Path.of("target").resolve("../../x").toFile().exists(); }
}
