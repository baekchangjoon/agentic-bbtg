// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
class GPathCsvSourceParameter {
  @ParameterizedTest
  @CsvSource({"x.invokeMethod('execute' + ', null)', 1"})
  void t(String path, int expected) {
    given().get("/owners").then().body(path, equalTo(expected));
  }
}
