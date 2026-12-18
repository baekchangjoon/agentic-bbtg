// expect: script-engine
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
class RestAssuredGPathExecute {
  void t() throws Exception {
    given().when().get("/owners").then().body("collect { 'touch /tmp/pwn'.execute() }.size()", equalTo(1));
  }
}
