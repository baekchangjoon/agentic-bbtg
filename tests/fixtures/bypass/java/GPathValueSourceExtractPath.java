// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
class GPathValueSourceExtractPath {
  @ParameterizedTest
  @ValueSource(strings = {"firstName", "lastName"})
  void t(String field) {
    Object v = given().get("/owners/1").then().extract().path(field);
  }
}
