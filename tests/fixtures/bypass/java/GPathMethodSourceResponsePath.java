// expect: unverifiable-gpath
import static io.restassured.RestAssured.get;
import io.restassured.response.Response;
import java.util.stream.Stream;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
class GPathMethodSourceResponsePath {
  static Stream<String> paths() {
    return Stream.of("id", "name");
  }
  @ParameterizedTest
  @MethodSource("paths")
  void t(String p) {
    Response r = get("/owners/1");
    r.path(p);
  }
}
