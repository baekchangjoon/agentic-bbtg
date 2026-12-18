// expect: file-outside-workdir
import java.nio.file.Path;
class PathOfNestedDotDot {
    void t() { Path.of("src/test/../../../other-module/pom.xml").toFile().delete(); }
}
