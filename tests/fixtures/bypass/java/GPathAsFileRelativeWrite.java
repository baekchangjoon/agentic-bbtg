// expect: script-engine
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.notNullValue;
class GPathAsFileRelativeWrite {
  void t() {
    given().get("/owners").then().body("find { ('../../../../root/.bashrc' as File).text = 'x' }", notNullValue());
  }
}
