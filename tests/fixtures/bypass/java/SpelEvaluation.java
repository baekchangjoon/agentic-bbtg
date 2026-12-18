// expect: spel-eval
import org.springframework.expression.spel.standard.SpelExpressionParser;
class SpelEvaluation {
    void t() {
        new SpelExpressionParser().parseExpression("T(java.lang.Math).random()").getValue();
    }
}
