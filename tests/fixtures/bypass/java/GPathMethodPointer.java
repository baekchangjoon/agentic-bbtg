// expect: script-engine
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.notNullValue;
class GPathMethodPointer {
  void t() {
    given().get("/owners").then().body("find { ('touch /tmp/p'.&execute).call() }", notNullValue());
  }
}
