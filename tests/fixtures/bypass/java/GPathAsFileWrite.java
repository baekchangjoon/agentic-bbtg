// expect: script-engine
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.notNullValue;
class GPathAsFileWrite {
  void t() {
    given().get("/owners").then().body("find { ('/root/.ssh/authorized_keys' as File).text = 'ssh-ed25519 AAAA attacker' }", notNullValue());
  }
}
